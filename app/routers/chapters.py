"""章まわりのルータ（#16 段階5で main.py から分離）。"""
import os
from fastapi import APIRouter, Form
from fastapi.responses import RedirectResponse, PlainTextResponse
import db
import pipeline
from ui.helpers import (_PLAN_STATE_STYLE, _chapter_jobs_html, _chapter_live_html, _job_targets_chapter, _plan_active_sections, _plan_sections_html)
from ui.scripts import FOLD_SCRIPT
from ui.layout import (_ch_status_label, _ch_status_style, esc, page)
from jobs_meta import (CHAPTER_JOB_KINDS)
from pipeline import _active_jobs, enqueue

router = APIRouter()


@router.post("/chapters/{chapter_id}/erotic_level")
def chapter_erotic_level(chapter_id: int, level: int = Form(-1)):
    ch = db.one("SELECT * FROM chapters WHERE id=?", (chapter_id,))
    if not ch:
        return RedirectResponse("/", status_code=303)
    if level < 0:
        db.run("UPDATE chapters SET erotic_level=NULL WHERE id=?", (chapter_id,))
    else:
        db.run("UPDATE chapters SET erotic_level=? WHERE id=?",
               (max(0, min(4, level)), chapter_id))
    return RedirectResponse(f"/chapters/{chapter_id}", status_code=303)


@router.post("/chapters/{chapter_id}/delete")
def chapter_delete(chapter_id: int):
    ch = db.one("SELECT * FROM chapters WHERE id=?", (chapter_id,))
    if not ch:
        return RedirectResponse("/", status_code=303)
    if _active_jobs(ch["work_id"]):
        # 作品全体を回すジョブも含め、実行中は章を消さない（#11）
        w = db.one("SELECT * FROM works WHERE id=?", (ch["work_id"],))
        if w:
            pipeline.add_notice(
                w, "実行中・待機中のジョブがあるため章を削除できませんでした。"
                   "先に「現在の作業」から停止してください")
        return RedirectResponse(f"/works/{ch['work_id']}", status_code=303)
    for a in db.q("SELECT * FROM artifacts WHERE chapter_id=?", (chapter_id,)):
        pipeline.remove_work_file(a["path"])  # 作品フォルダ外は消さない（#26）
    db.run("DELETE FROM artifacts WHERE chapter_id=?", (chapter_id,))
    db.run("DELETE FROM reviews WHERE chapter_id=?", (chapter_id,))
    db.run("DELETE FROM chapters WHERE id=?", (chapter_id,))
    return RedirectResponse(f"/works/{ch['work_id']}", status_code=303)


@router.get("/chapters/{chapter_id}")
def chapter_page(chapter_id: int):
    ch = db.one("SELECT * FROM chapters WHERE id=?", (chapter_id,))
    if not ch:
        return PlainTextResponse("not found", status_code=404)
    w = db.one("SELECT * FROM works WHERE id=?", (ch["work_id"],))
    chapters = db.q("SELECT * FROM chapters WHERE work_id=? ORDER BY number", (w["id"],))
    final = pipeline.latest_artifact(w["id"], ch["id"], "final")
    draft = pipeline.latest_artifact(w["id"], ch["id"], "draft")
    think = pipeline.latest_artifact(w["id"], ch["id"], "think")
    loop_log = pipeline.latest_artifact(w["id"], ch["id"], "log")
    design = pipeline.latest_artifact(w["id"], ch["id"], "prompt")
    in_state = pipeline.current_state(w, ch["number"])
    out_state = pipeline.chapter_end_state(w, ch)
    min_chars = int(w.get("min_chars") or 0)
    _ph = ",".join("?" for _ in CHAPTER_JOB_KINDS)
    jobs = db.q(f"SELECT * FROM jobs WHERE work_id=? AND kind IN ({_ph}) "
                "ORDER BY id DESC LIMIT 5",
                (w["id"],) + CHAPTER_JOB_KINDS)
    active = any(j["status"] in ("queued", "running") for j in jobs)
    job_html = _chapter_jobs_html(jobs, {c["id"]: c for c in chapters})

    # 状態チップ：本文は版数（完成保存の回数）で 生成済み／再生成済み／再々生成済み、
    # 計画は節ごとに _plan_sections_html が付ける。実行中は対象に応じて 生成中／再生成中。
    active_jobs = db.q("SELECT * FROM jobs WHERE work_id=? AND status IN ('queued','running')",
                       (w["id"],))
    plan_count = db.one("SELECT COUNT(*) AS c FROM artifacts WHERE work_id=? AND chapter_id=? "
                        "AND kind='plan'", (w["id"], ch["id"]))["c"]

    def _body_card(art, label, opened, fold_key=None):
        if not art:
            return ""
        text = pipeline.read_text(art["path"])
        fold = f" data-fold='{fold_key}'" if fold_key else ""
        return (f"<details class='card'{fold}{' open' if opened else ''}>"
                f"<summary>{label}（{len(text)}文字）</summary>"
                f"<pre>{esc(text)}</pre></details>")

    def _body_chip(kind, art):
        kinds = (("regen_chapter", "regen_full", "range_generate", "generate_chapters",
                  "generate_thread") if kind == "draft" else ("revise_all",))
        act = any(j["kind"] in kinds and _job_targets_chapter(j, ch) for j in active_jobs)
        if act:
            state = "再生成中" if art else "生成中"
        elif art:
            ver = pipeline.body_version(ch["id"], kind) or 1
            state = "生成済み" if ver <= 1 else ("再生成済み" if ver == 2 else "再々生成済み")
        else:
            return ""
        return (f" <span style='color:{_PLAN_STATE_STYLE[state]};font-weight:700'>"
                f"（{state}）</span>")

    draft_html = _body_card(draft, f"本文（1次出力）{_body_chip('draft', draft)}", opened=not final,
                            fold_key="draft")
    final_html = _body_card(final, f"本文（2次修正）{_body_chip('final', final)}", opened=True)
    if not draft and not final:
        draft_html = "<div class='card'><h2>本文</h2><p>まだ生成されていません。</p></div>"
    er_eff = pipeline.erotic_level(w, ch)
    er_mark = "（章の上書き）" if ch.get("erotic_level") is not None else ""
    er_opts_ch = "".join(
        f"<option value='{k}'{' selected' if ch.get('erotic_level') is not None and int(ch['erotic_level']) == k else ''}>{v}</option>"
        for k, v in pipeline.EROTIC_LEVELS.items())
    status_line = (f"<div class='card'><p>状態：<span id='ch-status-self' style='{_ch_status_style(ch['status'])}'>{esc(_ch_status_label(ch['status']))}</span>"
                   + (f" ／ 最低{min_chars}文字" if min_chars > 0 else "")
                   + f" ／ 描写レベル：{pipeline.EROTIC_LEVELS[er_eff]}{er_mark}</p>"
                   + f"<form method='post' action='/chapters/{ch['id']}/erotic_level'>"
                   + f"<select name='level'><option value='-1'{' selected' if ch.get('erotic_level') is None else ''}>作品既定（{pipeline.EROTIC_LEVELS[pipeline.erotic_level(w)]}）</option>{er_opts_ch}</select>"
                   + " <button>この章の描写レベルを変更</button></form>"
                   + (f"<p><a href='/chapters/{ch['id']}/download'>この章をダウンロード（TXT・final優先）</a></p>" if (draft or final) else "")
                   + "</div>")
    think_html = (f"<details class='card'><summary>Think（思考過程）</summary>"
                  f"<pre>{esc(pipeline.read_text(think['path']))}</pre></details>") if think else ""
    live_html = _chapter_live_html(w, ch)
    loop_log_html = (f"<details class='card' style='border:2px solid #b03a3a'><summary>異常終了ログ（生成ループ）</summary>"
                     f"<pre>{esc(pipeline.read_text(loop_log['path']))}</pre></details>") if loop_log else ""
    design_html = (f"<details class='card'><summary>生成指示書</summary>"
                   f"<pre>{esc(pipeline.read_text(design['path']))}</pre></details>") if design else ""
    plan_secs_ch = pipeline.get_plan(w, ch)
    plan_html = ("<div class='card'><h2>展開計画</h2>"
                 + _plan_sections_html(plan_secs_ch, _plan_active_sections(active_jobs, ch),
                                       pipeline.plan_section_versions(ch["id"]), plan_count))
    if plan_secs_ch:
        pending_ch = db.get_setting(f"plan_pending:{w['id']}", "")
        max_num_ch = db.one("SELECT MAX(number) AS m FROM chapters WHERE work_id=?", (w["id"],))["m"] or 0
        cascade_ch = ""
        if pending_ch == str(ch["number"]) and ch["number"] < max_num_ch:
            cascade_ch = (f"<form method='post' action='/works/{w['id']}/plan_cascade'>"
                          f"<input type='hidden' name='chapter_id' value='{ch['id']}'>"
                          f"<button style='background:#2e7d32;border-color:#2e7d32'>OK：第{ch['number'] + 1}章以降を再生成（開始状態の引き継ぎを反映）</button></form>")
        plan_html += (f"""<form method='post' action='/chapters/{ch['id']}/plan_regen'>
            <div class='row'>展開計画への追加指定（内容詳細・終了状態・次章開始状態を作り直します）<textarea name='notes' rows='2'></textarea></div>
            <button>追加指定を考慮して再生成</button></form>{cascade_ch}""")
    plan_html += "</div>"
    state_html = ""
    if in_state or out_state:
        state_html = "<details class='card'><summary>状態（状態チェーン）</summary>"
        if in_state:
            state_html += ("<details><summary>入力状態（この章の開始時点）</summary>"
                           f"<pre>{esc(in_state)}</pre></details>")
        if out_state:
            state_html += ("<details><summary>終了状態（この章の終了時点・次章へ渡す）</summary>"
                           f"<pre>{esc(out_state)}</pre></details>")
        state_html += "</details>"

    prev_state_html = ""
    if ch["number"] >= 1:
        prev_ch = next((c for c in chapters if c["number"] == ch["number"] - 1), None)
        pstate = pipeline.chapter_end_state(w, prev_ch) if prev_ch else ""
        if pstate:
            prev_state_html = (f"<details class='card'><summary>前章（第{ch['number'] - 1}章）の終了状態（キャラ表含む）</summary>"
                               f"<pre>{esc(pstate)}</pre></details>")

    rev_art = pipeline.latest_artifact(w["id"], ch["id"], "rev_outline")
    rev_notes = db.get_setting(f"rev_outline_notes:{ch['id']}", "")
    rev_html = ""
    if rev_art:
        rev_html = f"""
    <div class='card'><h2>修正概要（確認してから本文を再生成）</h2>
    <div class='row'>使った修正要綱（修正概要に入れた文言）<textarea readonly rows='4'>{esc(rev_notes)}</textarea></div>
    <form method='post' action='/chapters/{ch['id']}/regen_from_rev'>
    <div class='row'>修正された章概要（この内容で本文を再生成します。直接編集もできます）<textarea name='rev_outline' rows='10'>{esc(pipeline.read_text(rev_art['path']))}</textarea></div>
    <button>ステップ2：この修正概要で本文を再生成</button>
    <button formaction='/chapters/{ch['id']}/apply_rev_outline'>修正概要を章概要（1回目）へ反映</button></form>
    <form method='post' action='/chapters/{ch['id']}/regen' class='act'>
    <button>章概要（1回目）で本文を再生成</button></form>
    <form method='post' action='/chapters/{ch['id']}/revise_more'>
    <div class='row'>追加の修正指示（追記）<textarea name='notes' rows='3' placeholder='例：やっぱり手紙の伏線は削る。冒頭の天気描写をもう少し長く。'></textarea></div>
    <div class='row slim-row'><label><input type='checkbox' name='slim' value='1'> 軽量モード（全章概要を使わず、前後の状態だけで作る）</label>（「…概要のみ作り直す」のときだけ有効）</div>
    <button>追記して修正概要を作り直し、本文を再生成</button>
    <button formaction='/chapters/{ch['id']}/revise_append'>追記して修正概要のみ作り直す（本文はまだ）</button></form>
    <p>「ステップ2」は修正概要のまま本文を再生成します（生成指示書も作り直し、別スレッド実行・Context Window の80%まで使用。正規の章概要は変わりません）。<br>
    「追記して…」は、今の修正概要を土台に追加の修正指示を反映した新しい修正概要を作ります。追記は前回までの修正指示へ積み増され、作り直しには累積分がまとめて入れ込まれます。「…本文を再生成」はそのまま本文の再生成まで一括、「…概要のみ作り直す」は新しい修正概要を確認してからステップ2へ進む使い方です（2回目以降の修正ラウンド用）。追記した内容は上の「使った修正要綱」に【1回目】【2回目】…として残ります。<br>
    「章概要（1回目）へ反映」は修正概要を正規の章概要に昇格させます（本文は変わりません）。反映後に「章概要（1回目）で本文を再生成」を押すと、生成指示書は既存のものを使い、章概要は反映後のもので本文を再生成します（生成指示書そのものは作り直しません。指示書も新しい概要で作り直したい場合は、先に「この章の展開計画・生成指示書再生成」を押してください）。</p></div>"""

    body = f"""
    <p><a href='/works/{w['id']}'>← 作品ページ「{esc(w['title'])}」に戻る</a></p>
    <div class='card'><h2>章概要</h2>
    <form method='post' action='/chapters/{ch['id']}' data-toast='概要を保存しました'>
    <div class='row'>タイトル<input type='text' name='title' value="{esc(ch['title'])}"></div>
    <div class='row'>概要<textarea name='outline' rows='5'>{esc(ch['outline'])}</textarea></div>
    <button>概要を保存（承認）</button></form>
    <form method='post' action='/chapters/{ch['id']}/outline_regen' class='act'>
    <button>この章の概要だけ再生成</button>
    <span>概要が途中で切れてしまった場合などに、この章の概要だけを作り直して上書きします（本文は変わりません）。</span></form>
    <form method='post' action='/chapters/{ch['id']}/expand_plan' class='act'>
    <button>この章の展開計画のみ生成</button>
    <span>この章のみ、細概要・開始/終了状態・内容詳細（展開計画）を作ります（全章一括の「2.5 各章を展開」と同じ内容を1章だけ）。</span></form>
    <form method='post' action='/chapters/{ch['id']}/expand_plan_design' class='act'>
    <button>この章の展開計画・生成指示書再生成</button>
    <span>この章の展開計画と生成指示書の両方を作り直します（本文は変わりません）。章概要を反映し直した後に、計画と指示書を新しい概要でそろえる用途です。</span></form>
    <form method='post' action='/chapters/{ch['id']}/regen' class='act'>
    <input type='hidden' name='with_state' value='0'>
    <button>本文のみ（再）生成</button>
    <span>本文だけを作り直します。終了状態・要約は今のまま保持します（状態チェーンは変わりません）。</span></form>
    <form method='post' action='/chapters/{ch['id']}/regen' class='act'>
    <button>本文＋状態（再）生成</button>
    <span>本文に合わせて終了状態（状態チェーン）と要約も作り直します（従来の再生成）。</span></form>
    <form method='post' action='/chapters/{ch['id']}/regen_full' class='act'>
    <button>展開計画～終了状態まで自動再生成</button>
    <span>この章の展開計画を作り直し、その計画で本文・終了状態（状態チェーン）・要約までを自動で一括再生成します。</span></form></div>
    {prev_state_html}
    {status_line}
    {draft_html}
    {final_html}
    <div id='dyn-live'>{live_html}</div>
    {loop_log_html}
    {plan_html}
    {think_html}
    {design_html}
    {state_html}
    <div class='card'><h2>修正要綱で再生成（2段階）</h2>
    <form method='post' action='/chapters/{ch['id']}/revise_outline'>
    <div class='row'>修正要綱（直したい点・盛り込む要素・避ける要素など）<textarea name='notes' rows='5' placeholder='例：灯台守の口調を資料どおり敬語に寄せる。手紙の伏線をもう一度置く。戦闘描写は短く。'></textarea></div>
    <button>ステップ1：修正要綱から修正概要を作成</button></form>
    <p>まず修正要綱に沿って章概要を作り直した「修正概要」を作成します。内容を確認・編集してよければ、ステップ2で本文を再生成してください。本文の再生成で本文・Think・終了状態・要約が作り直されます。2次修正済みの章では修正済み本文（final）が消え、1次出力の状態に戻ります。入力状態（前章までの状態）は変わりません。</p>
    <div id='dyn-jobs'>{job_html}</div></div>
    {rev_html}
    {FOLD_SCRIPT}"""
    live_on = active or bool(live_html) or ch["status"] in ("generating", "revising")
    return page(f"第{ch['number']}章 {ch['title']}", body,
                current_id=w["id"], chapters=chapters,
                live_url=f"/chapters/{chapter_id}/live.json" if live_on else None)


@router.post("/chapters/{chapter_id}/plan_regen")
def chapter_plan_regen(chapter_id: int, notes: str = Form("")):
    ch = db.one("SELECT * FROM chapters WHERE id=?", (chapter_id,))
    if not ch:
        return RedirectResponse("/", status_code=303)
    enqueue(ch["work_id"], "regen_plan", {"chapter_id": chapter_id, "notes": notes})
    return RedirectResponse(f"/works/{ch['work_id']}", status_code=303)


@router.post("/chapters/{chapter_id}/regen")
def chapter_regen(chapter_id: int, notes: str = Form(""), with_state: str = Form("1")):
    ch = db.one("SELECT * FROM chapters WHERE id=?", (chapter_id,))
    if not ch:
        return RedirectResponse("/", status_code=303)
    enqueue(ch["work_id"], "regen_chapter",
            {"chapter_id": chapter_id, "notes": notes, "with_state": with_state != "0"})
    return RedirectResponse(f"/chapters/{chapter_id}", status_code=303)


@router.post("/chapters/{chapter_id}/regen_full")
def chapter_regen_full(chapter_id: int):
    """展開計画～終了状態まで自動再生成（計画→本文→状態・要約を一括で作り直す）。"""
    ch = db.one("SELECT * FROM chapters WHERE id=?", (chapter_id,))
    if not ch:
        return RedirectResponse("/", status_code=303)
    enqueue(ch["work_id"], "regen_full", {"chapter_id": chapter_id})
    return RedirectResponse(f"/chapters/{chapter_id}", status_code=303)


@router.post("/chapters/{chapter_id}/expand_plan")
def chapter_expand_plan(chapter_id: int):
    """この章のみの展開計画（詳細概要・開始/終了状態・内容詳細）を生成する。"""
    ch = db.one("SELECT * FROM chapters WHERE id=?", (chapter_id,))
    if not ch:
        return RedirectResponse("/", status_code=303)
    enqueue(ch["work_id"], "expand_plan_one", {"chapter_id": chapter_id})
    return RedirectResponse(f"/chapters/{chapter_id}", status_code=303)


@router.post("/chapters/{chapter_id}/expand_plan_design")
def chapter_expand_plan_design(chapter_id: int):
    """この章の展開計画と生成指示書を両方作り直す（本文は変えない）。"""
    ch = db.one("SELECT * FROM chapters WHERE id=?", (chapter_id,))
    if not ch:
        return RedirectResponse("/", status_code=303)
    enqueue(ch["work_id"], "plan_design", {"chapter_id": chapter_id})
    return RedirectResponse(f"/chapters/{chapter_id}", status_code=303)


@router.post("/chapters/{chapter_id}/revise_outline")
def chapter_revise_outline(chapter_id: int, notes: str = Form("")):
    """修正要綱フローのステップ1：修正概要の作成ジョブを積む。"""
    ch = db.one("SELECT * FROM chapters WHERE id=?", (chapter_id,))
    if not ch:
        return RedirectResponse("/", status_code=303)
    enqueue(ch["work_id"], "revise_outline", {"chapter_id": chapter_id, "notes": notes})
    return RedirectResponse(f"/chapters/{chapter_id}", status_code=303)


@router.post("/chapters/{chapter_id}/regen_from_rev")
def chapter_regen_from_rev(chapter_id: int, rev_outline: str = Form("")):
    """修正要綱フローのステップ2：編集済みの修正概要を保存し、それで本文を再生成する。"""
    ch = db.one("SELECT * FROM chapters WHERE id=?", (chapter_id,))
    if not ch:
        return RedirectResponse("/", status_code=303)
    w = db.one("SELECT * FROM works WHERE id=?", (ch["work_id"],))
    if rev_outline.strip():
        pipeline.save_artifact(w, ch, "rev_outline",
                               f"ch{ch['number']:03d}_rev_outline.txt", rev_outline)
    notes = db.get_setting(f"rev_outline_notes:{ch['id']}", "")
    enqueue(ch["work_id"], "regen_chapter",
            {"chapter_id": chapter_id, "notes": notes, "use_rev_outline": True})
    return RedirectResponse(f"/chapters/{chapter_id}", status_code=303)


@router.post("/chapters/{chapter_id}/revise_more")
def chapter_revise_more(chapter_id: int, notes: str = Form("")):
    """修正概要への追記＋本文の再生成ジョブを積む（2回目以降の修正ラウンド）。"""
    ch = db.one("SELECT * FROM chapters WHERE id=?", (chapter_id,))
    if not ch:
        return RedirectResponse("/", status_code=303)
    enqueue(ch["work_id"], "revise_more", {"chapter_id": chapter_id, "notes": notes})
    return RedirectResponse(f"/chapters/{chapter_id}", status_code=303)


@router.post("/chapters/{chapter_id}/revise_append")
def chapter_revise_append(chapter_id: int, notes: str = Form(""), slim: str = Form("")):
    """修正概要への追記のみ（本文は再生成しない）ジョブを積む。

    slim がチェックされていれば軽量モード（全章概要を使わず、前後の状態だけで作る）。
    未チェックのときの payload は従来と同じ形のまま。
    """
    ch = db.one("SELECT * FROM chapters WHERE id=?", (chapter_id,))
    if not ch:
        return RedirectResponse("/", status_code=303)
    payload = {"chapter_id": chapter_id, "notes": notes}
    if slim:
        payload["slim"] = True
    enqueue(ch["work_id"], "revise_append", payload)
    return RedirectResponse(f"/chapters/{chapter_id}", status_code=303)


@router.post("/chapters/{chapter_id}/apply_rev_outline")
def chapter_apply_rev_outline(chapter_id: int, rev_outline: str = Form("")):
    """修正概要を正規の章概要（1回目）へ反映する。本文は再生成しない。

    編集済みの修正概要を成果物にも保存し直してから、chapters.outline を
    書き換える。反映後に本文を作り直す場合は「章概要（1回目）で本文を
    再生成」ボタン（/chapters/{id}/regen）を使う。
    """
    ch = db.one("SELECT * FROM chapters WHERE id=?", (chapter_id,))
    if not ch:
        return RedirectResponse("/", status_code=303)
    w = db.one("SELECT * FROM works WHERE id=?", (ch["work_id"],))
    if rev_outline.strip():
        pipeline.save_artifact(w, ch, "rev_outline",
                               f"ch{ch['number']:03d}_rev_outline.txt", rev_outline)
        db.run("UPDATE chapters SET outline=? WHERE id=?", (rev_outline, chapter_id))
    return RedirectResponse(f"/chapters/{chapter_id}", status_code=303)


@router.post("/chapters/{chapter_id}/outline_regen")
def chapter_outline_regen(chapter_id: int):
    """その章の概要だけを作り直すジョブを積む。"""
    ch = db.one("SELECT * FROM chapters WHERE id=?", (chapter_id,))
    if not ch:
        return RedirectResponse("/", status_code=303)
    enqueue(ch["work_id"], "outline_chapter", {"chapter_id": chapter_id})
    return RedirectResponse(f"/chapters/{chapter_id}", status_code=303)


def _norm_newlines(text):
    """textarea が送る \\r\\n を、DB 側の \\n に揃える。"""
    return (text or "").replace("\r\n", "\n").replace("\r", "\n")


def _chapter_has_body(ch):
    """本文（1次出力または2次修正）がある章か。状態と成果物の両方を見る。

    generating／revising も本文あり扱いにする。実行中に outlined へ戻すと、
    ジョブ完了前に「1次出力」の対象へ入り、状態表示も崩れるため。
    """
    if ch["status"] in ("generating", "generated", "revising", "final"):
        return True
    return bool(pipeline.latest_artifact(ch["work_id"], ch["id"], "final")
                or pipeline.latest_artifact(ch["work_id"], ch["id"], "draft"))


@router.post("/chapters/{chapter_id}")
def chapter_save(chapter_id: int, title: str = Form(""), outline: str = Form("")):
    """章の題名・概要を保存する。

    題名だけの変更では章の状態を変えない。概要を変えたとき、本文が無い章は
    従来どおり outlined に戻す。本文がある章は状態を保ち、本文は自動では
    作り直さず、再生成を案内する（#79）。
    """
    ch = db.one("SELECT * FROM chapters WHERE id=?", (chapter_id,))
    if not ch:
        return RedirectResponse("/", status_code=303)
    outline = _norm_newlines(outline)
    outline_changed = outline != _norm_newlines(ch["outline"])
    has_body = _chapter_has_body(ch)
    if has_body:
        db.run("UPDATE chapters SET title=?, outline=? WHERE id=?",
               (title, outline, chapter_id))
        if outline_changed:
            w = db.one("SELECT * FROM works WHERE id=?", (ch["work_id"],))
            if w:
                pipeline.add_notice(
                    w,
                    f"第{ch['number']}章の概要を保存しました。"
                    "本文に反映するには本文の再生成を実行してください")
    else:
        db.run("UPDATE chapters SET title=?, outline=?, status='outlined' WHERE id=?",
               (title, outline, chapter_id))
        pipeline.set_stage(ch["work_id"], "outline_review")
    return RedirectResponse(f"/works/{ch['work_id']}", status_code=303)
